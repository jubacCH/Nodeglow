"""install.sh: ClickHouse moved one LTS release at a time (fake docker CLI).

The functions are loaded with NODEGLOW_INSTALL_SOURCED=1 and run by /bin/sh
against a fake ``docker`` on PATH that keeps its state in a JSON file. The
updater's version of the same logic is tested in test_image_update.py.
"""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

INSTALL_SH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install.sh")
BUNDLE_SH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "make-offline-bundle.sh")

CH = "clickhouse/clickhouse-server"
CH_OLD = f"{CH}:24.8-alpine"
CH_NEW = f"{CH}:26.8-alpine"

FAKE_DOCKER = r'''
import json, os, re, signal, sys

path = os.environ["FAKE_DOCKER_STATE"]
with open(path) as fh:
    st = json.load(fh)
argv = sys.argv[1:]
st["calls"].append(argv)
rc, out, err = 0, "", ""


def version(image):
    return image.rsplit(":", 1)[1].split("-")[0]


def code(image):
    major, minor = version(image).split(".")[:2]
    return int(major) * 100 + int(minor)


def compose_image_of(install):
    with open(os.path.join(install, "docker-compose.yml")) as fh:
        return re.search(r"image:\s*(\S*clickhouse-server\S*)", fh.read())[1]


def compose_image():
    return compose_image_of(argv[argv.index("--project-directory") + 1])


if argv[0] == "compose":
    if argv[-4:] == ["ps", "-a", "-q", "clickhouse"] and st["ps_fail"] \
            and st["ps_fail_after"] in st["started"]:
        # The daemon has trouble right after this step failed.
        st["ps_fail"] -= 1
        rc, err = 1, "Cannot connect to the Docker daemon"
    elif argv[-4:] == ["ps", "-a", "-q", "clickhouse"]:
        out = st["id"] + "\n" if st["running"] else ""
    elif argv[-3:] == ["ps", "-q", "clickhouse"]:
        out = st["id"] + "\n" if st["running"] and not st["stopped"] else ""
    elif "up" in argv and argv[-1] == "clickhouse":
        st["running"] = compose_image()
        st["stopped"] = False
        # A real server needs a while before it answers.
        st["silent"] = st["slow_start"]
    elif argv[-3:] == ["config", "--format", "json"]:
        # Pretty-printed like compose v2; the project name comes first.
        out = '{\n  "name": "nodeglow",\n  "services": {}\n}\n'
elif argv[0] == "inspect" and argv[2] == "{{.Config.Image}}":
    out = st["running"] or ""
elif argv[0] == "inspect" and argv[2] == "{{.State.Status}}":
    out = "exited" if st["steps"].get(argv[3]) in st["fail"] else "running"
elif argv[0] == "exec":
    name = argv[1]
    image = st["running"] if name == st["id"] and not st["stopped"] else st["steps"].get(name)
    if name == st["id"] and st["silent"] > 0:
        st["silent"] -= 1
        image = None
    if name == st["id"] and image and st["guarded"] and code(image) >= 2608:
        # The guard of the compose file refuses data no 26.3 has opened.
        image = None
    if not image or image in st["fail"]:
        rc, err = 1, "Connection refused"
    else:
        out = version(image) + ".2.1\n"
elif argv[0] == "pull":
    if argv[-1] in st["pull_fail"]:
        rc, err = 1, "connection refused"
elif argv[0] == "image" and argv[1] == "inspect":
    rc = 0 if argv[-1] in st["loaded"] else 1
elif argv[0] == "stop":
    if argv[-1] in st["stop_fail"]:
        rc, err = 1, "Error response from daemon: cannot stop container"
        # The CLI gave up, but the daemon stopped it anyway.
        st["stopped"] = st["stopped"] or argv[-1] in st["stop_fail_stops"]
    elif argv[-1] == "ch1":
        st["stopped"] = True
elif argv[0] == "start" and argv[-1] in st["start_fail"]:
    rc, err = 1, "Cannot connect to the Docker daemon"
elif argv[0] == "start":
    st["stopped"] = False
elif argv[0] == "ps" and "--filter" in argv:
    label = argv[argv.index("--filter") + 1].removeprefix("label=")
    out = "".join(f"{n}\n" for n, lab in sorted(st["left"].items()) if lab == label)
elif argv[0] == "rm" and argv[-1] in st["rm_fail"]:
    rc, err = 1, "Error response from daemon: cannot remove container"
elif argv[0] == "rm" and argv[-1] in st["left"]:
    del st["left"][argv[-1]]
elif argv[0] == "run" and "--entrypoint" in argv:
    # The probe of the data directory (exit 10: no 26.3 has opened it).
    rc = st["probe_rc"] if st["probe_rc"] is not None else (10 if st["guarded"] else 11)
elif argv[0] == "run":
    if code(argv[-1]) >= 2603:
        st["guarded"] = False
    name = argv[argv.index("--name") + 1]
    st["steps"][name] = argv[-1]
    st["left"][name] = argv[argv.index("--label") + 1]
    st["started"].append(argv[-1])
    if argv[-1] == st["recreate_at"]:
        # A parallel `docker compose up -d` replaces the stopped container
        # with one on the compose file's image while this step runs.
        st["id"], st["stopped"] = "ch2", False
        st["running"] = compose_image_of(st["install"])
    if argv[-1] == st["kill_at"]:
        # The SSH session drops: install.sh dies while this step runs.
        st["kill_at"] = None
        with open(path, "w") as fh:
            json.dump(st, fh)
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(137)
elif argv[0] == "volume" and argv[1] == "ls":
    want = {f.removeprefix("label=") for f in argv[3::2]}
    out = "".join(f"{v}\n" for v in st["volumes"]
                  if {"com.docker.compose.project=nodeglow",
                      "com.docker.compose.volume=" + v.removeprefix("nodeglow_")} >= want)
elif argv[0] == "volume" and argv[1] == "inspect":
    rc = 0 if argv[-1] in st["volumes"] else 1
elif argv[0] == "logs":
    err = "Code: 999. DB::Exception: cannot load metadata"

with open(path, "w") as fh:
    json.dump(st, fh)
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(rc)
'''


def compose(image, data=None):
    text = f"services:\n  clickhouse:\n    image: {image}\n    container_name: nodeglow-ch\n"
    if data:
        text += f"    volumes:\n      - {data}:/var/lib/clickhouse\n"
    return text


class Host:
    def __init__(self, tmp_path, running=CH_OLD, release=CH_NEW, fail=(), pull_fail=(),
                 loaded=(), bundle_images=None, kill_at=None, slow_start=0, recreate_at=None,
                 stop_fail=(), rm_fail=(), installed=None, data=None, volumes=(),
                 ps_fail=0, ps_fail_after=None, stop_fail_stops=(), start_fail=(),
                 guarded=False, probe_rc=None):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
        docker.chmod(0o755)
        self.state = tmp_path / "docker.json"
        self.state.write_text(json.dumps({
            "running": running, "stopped": False, "fail": list(fail),
            "pull_fail": list(pull_fail), "loaded": list(loaded),
            "steps": {}, "left": {}, "started": [], "calls": [], "kill_at": kill_at,
            "id": "ch1", "slow_start": slow_start, "silent": 0, "recreate_at": recreate_at,
            "install": str(tmp_path / "install"),
            "stop_fail": list(stop_fail), "rm_fail": list(rm_fail),
            "volumes": list(volumes), "ps_fail": ps_fail, "ps_fail_after": ps_fail_after,
            "stop_fail_stops": list(stop_fail_stops), "start_fail": list(start_fail),
            "guarded": guarded, "probe_rc": probe_rc}))
        self.src = tmp_path / "src"
        self.src.mkdir()
        (self.src / "docker-compose.yml").write_text(compose(release))
        if bundle_images is not None:
            (self.src / "images.txt").write_text(
                "".join(f"{image} sha256:{'0' * 64}\n" for image in bundle_images))
        self.install = tmp_path / "install"
        self.install.mkdir()
        (self.install / "docker-compose.yml").write_text(
            compose(installed or running or release, data))
        self.work = tmp_path / "work"
        self.work.mkdir()

    def env(self):
        return {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                "FAKE_DOCKER_STATE": str(self.state), "NODEGLOW_INSTALL_SOURCED": "1"}

    def prelude(self, offline=False, no_start=0):
        return textwrap.dedent(f"""\
            . "{INSTALL_SH}"
            SRC_DIR="{self.src}"; INSTALL_DIR="{self.install}"; WORK_DIR="{self.work}"
            mkdir -p "$WORK_DIR"  # cleanup removes it on exit, as in the real run
            OFFLINE_BUNDLE="{'bundle.tar.gz' if offline else ''}"; UPGRADE=1; NO_START={no_start}
            sleep() {{ :; }}
            """)

    def run(self, script, offline=False, no_start=0):
        return subprocess.run(["sh", "-c", self.prelude(offline, no_start) + script],
                              env=self.env(), capture_output=True, text=True, timeout=60)

    def upgrade(self, **kw):
        """What main() does for an upgrade around the ClickHouse functions."""
        return self.run('trap cleanup EXIT\n'
                        'clickhouse_plan\nclickhouse_pull\nclickhouse_arm\n'
                        'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                        # like the real one, `docker compose up -d` starts ClickHouse
                        'start_stack() { echo STACK_STARTED; dc up -d --no-deps clickhouse; }\n'
                        'print_summary() { :; }\n'
                        'start_or_prepare\n', **kw)

    @property
    def docker(self):
        return json.loads(self.state.read_text())

    def compose_file(self):
        return (self.install / "docker-compose.yml").read_text()


@pytest.fixture(autouse=True)
def _needs_sh():
    if not os.path.exists("/bin/sh"):
        pytest.skip("no /bin/sh")


def test_version_helpers(tmp_path):
    host = Host(tmp_path)
    r = host.run(f'ch_version {CH_NEW}; ch_version {CH}:latest; ch_version nonsense\n'
                 'ch_lts_between 24.8 26.8 | tr "\\n" " "; echo\n'
                 'ch_lts_between 26.3 26.8 | wc -l | tr -d " "\n'
                 f'ch_image_at {CH_NEW} 25.3\n'
                 f'ch_image_at {CH}:26.8.3.1-alpine 25.3; ch_image_at {CH}:26.8.3.1 25.3\n')
    assert r.returncode == 0, r.stderr
    assert r.stdout.split("\n")[:6] == ["26.8", "25.3 25.8 26.3 ", "0", f"{CH}:25.3-alpine",
                                        f"{CH}:25.3-alpine", f"{CH}:25.3"]


def test_upgrade_walks_every_lts_before_the_stack_starts(tmp_path):
    host = Host(tmp_path)
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    d = host.docker
    assert d["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    pulls = [i for i, c in enumerate(d["calls"]) if c[0] == "pull"]
    stop = d["calls"].index(["stop", "-t", "120", "ch1"])
    assert len(pulls) == 3 and max(pulls) < stop
    assert "STACK_STARTED" in r.stdout
    assert ["rm", "-f", "nodeglow-clickhouse-step-26.3"] in d["calls"]


def test_no_start_upgrade_walks_too_and_starts_only_clickhouse(tmp_path):
    host = Host(tmp_path)
    r = host.upgrade(no_start=1)
    assert r.returncode == 0, r.stderr
    d = host.docker
    assert d["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert d["running"] == CH_NEW and not d["stopped"]
    assert "STACK_STARTED" not in r.stdout
    assert "prepared; start with" in r.stdout
    ups = [c for c in d["calls"] if c[0] == "compose" and "up" in c]
    assert ups and all(c[-1] == "clickhouse" for c in ups)


def test_unchanged_version_touches_nothing(tmp_path):
    host = Host(tmp_path, running=CH_NEW, release=CH_NEW)
    r = host.upgrade(no_start=1)
    assert r.returncode == 0, r.stderr
    assert not any(c[0] in ("pull", "stop", "run") for c in host.docker["calls"])


def test_downgrade_is_refused_before_anything_changes(tmp_path):
    host = Host(tmp_path, running=CH_NEW, release=CH_OLD)
    r = host.run("clickhouse_plan; echo NOT_REACHED")
    assert r.returncode != 0
    assert "cannot go back to an older version" in r.stderr
    assert "NOT_REACHED" not in r.stdout
    assert not any(c[0] in ("pull", "stop", "run") for c in host.docker["calls"])


def test_pull_failure_stops_before_anything_changes(tmp_path):
    host = Host(tmp_path, pull_fail={f"{CH}:25.8-alpine"})
    r = host.run("clickhouse_plan; clickhouse_pull; echo NOT_REACHED")
    assert r.returncode != 0
    assert f"could not pull {CH}:25.8-alpine" in r.stderr
    assert "NOT_REACHED" not in r.stdout
    assert not any(c[0] == "stop" for c in host.docker["calls"])


def test_offline_bundle_must_carry_the_lts_images(tmp_path):
    host = Host(tmp_path, bundle_images=[CH_NEW, f"{CH}:25.3-alpine", f"{CH}:26.3-alpine"])
    r = host.run("clickhouse_plan; echo NOT_REACHED", offline=True)
    assert r.returncode != 0
    assert f"the bundle does not contain {CH}:25.8-alpine" in r.stderr
    assert "NOT_REACHED" not in r.stdout


def test_offline_images_from_the_bundle_or_the_host_are_enough(tmp_path):
    host = Host(tmp_path, bundle_images=[CH_NEW, f"{CH}:25.3-alpine", f"{CH}:26.3-alpine"],
                loaded={f"{CH}:25.8-alpine"})
    r = host.run("clickhouse_plan; clickhouse_pull; echo PLANNED", offline=True)
    assert r.returncode == 0, r.stderr
    assert "PLANNED" in r.stdout
    assert not any(c[0] == "pull" for c in host.docker["calls"])


def test_failed_step_holds_the_version_it_started(tmp_path):
    """25.8 crashes after it was started: nothing older may run on the data again."""
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"})
    r = host.upgrade()
    assert r.returncode != 0
    assert "ClickHouse 25.8 did not come up on the data" in r.stderr
    assert "cannot load metadata" in r.stderr
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in r.stderr
    assert host.compose_file() == compose(f"{CH}:25.8-alpine")
    d = host.docker
    assert d["running"] == f"{CH}:25.8-alpine" and not d["stopped"]
    assert (host.install / ".clickhouse-data-version").read_text() == "25.8\n"
    assert "STACK_STARTED" not in r.stdout


def test_rerun_after_a_failed_step_starts_that_version_again(tmp_path):
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"})
    host.upgrade()
    st = host.docker
    st["fail"] = []
    st["started"] = []
    # ClickHouse crash-loops on 25.8: it does not answer.
    st["stopped"] = True
    host.state.write_text(json.dumps(st))

    r = host.upgrade()

    assert r.returncode == 0, r.stderr
    assert host.docker["started"] == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert host.docker["running"] == CH_NEW


def test_failed_first_step_pins_that_step(tmp_path):
    """The new compose file is in place already: it must not keep naming 26.8."""
    host = Host(tmp_path, fail={f"{CH}:25.3-alpine"})
    r = host.upgrade(no_start=1)
    assert r.returncode != 0
    assert host.compose_file() == compose(f"{CH}:25.3-alpine")
    assert host.docker["running"] == f"{CH}:25.3-alpine" and not host.docker["stopped"]


def test_offline_bundle_lists_the_lts_images(tmp_path):
    """make-offline-bundle.sh computes the in-between images with install.sh's helpers."""
    script = textwrap.dedent(f"""\
        SCRIPT_DIR="{os.path.dirname(INSTALL_SH)}"
        die() {{ echo "die $*" >&2; exit 1; }}
        eval "$(sed -n '/^CLICKHOUSE_OLDEST_LTS=/p;/^installer_fn()/,/^}}/p;/^clickhouse_bundle_images()/,/^}}/p' "{BUNDLE_SH}")"
        clickhouse_bundle_images {CH_NEW}
        """)
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]


# ── Walk interrupted (SSH session dropped, host restarted) ───────────────────

def test_interrupted_walk_starts_the_recorded_version_once_more(tmp_path):
    host = Host(tmp_path, kill_at=f"{CH}:26.3-alpine")
    r = host.upgrade()
    assert r.returncode != 0 and "STACK_STARTED" not in r.stdout
    assert (host.install / ".clickhouse-data-version").read_text() == "26.3\n"
    d = host.docker
    assert d["stopped"] and d["running"] == CH_OLD
    assert "nodeglow-clickhouse-step-26.3" in d["left"]

    # install.sh again: the compose file in place already names 26.8.
    r = host.upgrade()

    assert r.returncode == 0, r.stderr
    d = host.docker
    assert d["started"][-1:] == [f"{CH}:26.3-alpine"]
    assert d["started"].count(f"{CH}:26.3-alpine") == 2
    assert d["started"].count(f"{CH}:25.3-alpine") == 1
    assert "ClickHouse 26.3 -> 26.8" in r.stdout
    assert not d["left"]
    assert "STACK_STARTED" in r.stdout


def test_interrupted_walk_never_goes_back_when_the_resumed_step_fails(tmp_path):
    host = Host(tmp_path, kill_at=f"{CH}:26.3-alpine")
    host.upgrade()
    st = host.docker
    st["fail"] = [f"{CH}:26.3-alpine"]
    host.state.write_text(json.dumps(st))

    r = host.upgrade()

    assert r.returncode != 0
    assert "ClickHouse 26.3 did not come up on the data" in r.stderr
    assert f"ClickHouse is starting on {CH}:26.3-alpine" in r.stderr
    assert host.compose_file() == compose(f"{CH}:26.3-alpine")
    assert host.docker["running"] == f"{CH}:26.3-alpine"


def test_interrupted_walk_with_every_step_done_starts_the_target(tmp_path):
    host = Host(tmp_path)
    (host.install / "docker-compose.yml").write_text(compose(CH_NEW))
    (host.install / ".clickhouse-data-version").write_text("26.8\n")
    st = host.docker
    st["stopped"] = True
    host.state.write_text(json.dumps(st))

    r = host.upgrade(no_start=1)

    assert r.returncode == 0, r.stderr
    d = host.docker
    assert d["started"] == []
    assert d["running"] == CH_NEW and not d["stopped"]
    assert not (host.install / ".clickhouse-data-version").exists()


def test_walk_removes_the_progress_record_when_done(tmp_path):
    host = Host(tmp_path)
    r = host.upgrade(no_start=1)
    assert r.returncode == 0, r.stderr
    assert not (host.install / ".clickhouse-data-version").exists()


def test_failure_message_does_not_claim_a_pin_that_failed(tmp_path):
    """The compose file names ClickHouse in a form the pin cannot rewrite."""
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"})
    (host.install / "docker-compose.yml").write_text(compose("${CH:-" + CH_NEW + "}"))
    r = host.run("clickhouse_plan\nclickhouse_pull\nstart_or_prepare\n")
    assert r.returncode != 0
    assert "could not be changed" in r.stderr
    assert "now pins it" not in r.stderr


def test_no_start_waits_for_clickhouse_before_removing_the_record(tmp_path):
    """ClickHouse needs a few seconds before it answers on the new version."""
    host = Host(tmp_path, slow_start=3)
    r = host.upgrade(no_start=1)
    assert r.returncode == 0, r.stderr
    assert not (host.install / ".clickhouse-data-version").exists()
    assert "ClickHouse moved to 26.8 and running" in r.stdout


def test_no_start_fails_when_clickhouse_never_answers(tmp_path):
    host = Host(tmp_path, slow_start=10_000)
    r = host.run('CH_WAIT_TRIES=5\nclickhouse_plan\nclickhouse_pull\n'
                 'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                 'start_or_prepare\n', no_start=1)
    assert r.returncode != 0
    assert "does not answer" in r.stderr
    assert "prepared; start with" not in r.stdout
    # the record stays: it still says how far the data got
    assert (host.install / ".clickhouse-data-version").read_text() == "26.8\n"


def test_failed_step_never_pins_below_a_clickhouse_started_meanwhile(tmp_path):
    """While 25.8 fails, a parallel compose up has started 26.8 on the data."""
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"}, recreate_at=f"{CH}:25.8-alpine")
    r = host.run('clickhouse_plan\nclickhouse_pull\n'
                 'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                 'start_or_prepare\n')
    assert r.returncode != 0
    assert "recreated meanwhile" in r.stderr
    assert host.compose_file() == compose(CH_NEW)
    assert host.docker["running"] == CH_NEW


def test_failed_step_with_a_failed_listing_retries_it(tmp_path):
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"}, ps_fail=1, ps_fail_after=f"{CH}:25.8-alpine")
    r = host.upgrade()
    assert r.returncode != 0
    assert f"ClickHouse is starting on {CH}:25.8-alpine" in r.stderr
    assert "recreated meanwhile" not in r.stderr
    assert host.compose_file() == compose(f"{CH}:25.8-alpine")
    assert host.docker["running"] == f"{CH}:25.8-alpine"


def test_failed_step_when_docker_cannot_list_clickhouse_never_pins_the_target(tmp_path):
    """25.8 fails and docker cannot list ClickHouse any more: pin 25.8, start nothing."""
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"}, ps_fail=10**6,
                ps_fail_after=f"{CH}:25.8-alpine")
    r = host.upgrade()
    assert r.returncode != 0
    assert "Docker cannot list the ClickHouse container" in r.stderr
    assert "Do NOT run docker compose up -d" in r.stderr
    assert "recreated meanwhile" not in r.stderr
    assert host.compose_file() == compose(f"{CH}:25.8-alpine")
    assert (host.install / ".clickhouse-data-version").read_text() == "25.8\n"
    assert "STACK_STARTED" not in r.stdout
    assert not any(c[0] == "compose" and "up" in c for c in host.docker["calls"])
    assert host.docker["stopped"]


def test_rerun_after_a_failed_listing_continues_the_move(tmp_path):
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"}, ps_fail=10**6,
                ps_fail_after=f"{CH}:25.8-alpine")
    assert host.upgrade().returncode != 0
    st = host.docker
    st["fail"], st["ps_fail"] = [], 0
    host.state.write_text(json.dumps(st))
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert host.docker["started"][-2:] == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert host.docker["running"] == CH_NEW
    assert host.compose_file() == compose(CH_NEW)


def test_step_containers_have_no_network(tmp_path):
    host = Host(tmp_path)
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    runs = [c for c in host.docker["calls"] if c[0] == "run"]
    assert runs and all(c[c.index("--network") + 1] == "none" for c in runs)


def test_moving_upgrade_has_clickhouse_on_the_target_before_the_stack_starts(tmp_path):
    """The full `docker compose up` also starts the new updater, whose
    start-up catch-up must not find ClickHouse still stopped on its old image."""
    host = Host(tmp_path, slow_start=3)
    r = host.run('clickhouse_plan\nclickhouse_pull\n'
                 'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                 'start_stack() {\n'
                 '  id=$(dc ps -q clickhouse)\n'
                 '  echo "STACK_STARTED on $(docker exec "$id" clickhouse-client'
                 ' --query "SELECT version()")"\n'
                 '  [ -e "$INSTALL_DIR/.clickhouse-data-version" ] && echo RECORD_LEFT\n'
                 '  return 0\n'
                 '}\n'
                 'print_summary() { :; }\n'
                 'start_or_prepare\n')
    assert r.returncode == 0, r.stderr
    assert "STACK_STARTED on 26.8." in r.stdout
    assert "RECORD_LEFT" not in r.stdout


def test_moving_upgrade_does_not_start_the_stack_when_clickhouse_never_answers(tmp_path):
    host = Host(tmp_path, slow_start=10_000)
    r = host.run('CH_WAIT_TRIES=5\nclickhouse_plan\nclickhouse_pull\n'
                 'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                 'start_stack() { echo STACK_STARTED; }\nprint_summary() { :; }\n'
                 'start_or_prepare\n')
    assert r.returncode != 0
    assert "does not answer" in r.stderr
    assert "STACK_STARTED" not in r.stdout
    assert (host.install / ".clickhouse-data-version").read_text() == "26.8\n"


def test_stop_failure_pins_the_running_version(tmp_path):
    """Nothing was started yet: the compose file goes back to the version that runs,
    so the next `docker compose up -d` does not jump straight to 26.8."""
    host = Host(tmp_path, stop_fail={"ch1"})
    r = host.upgrade()
    assert r.returncode != 0
    assert "could not stop ClickHouse" in r.stderr
    assert f"ClickHouse stays on {CH_OLD}" in r.stderr
    assert "run install.sh again" in r.stderr
    assert host.compose_file() == compose(CH_OLD)
    d = host.docker
    assert d["started"] == [] and d["running"] == CH_OLD and not d["stopped"]
    assert not (host.install / ".clickhouse-data-version").exists()
    assert "STACK_STARTED" not in r.stdout


def test_rerun_after_a_stop_failure_continues_the_move(tmp_path):
    host = Host(tmp_path, stop_fail={"ch1"})
    host.upgrade()
    st = host.docker
    st["stop_fail"] = []
    host.state.write_text(json.dumps(st))

    r = host.upgrade()

    assert r.returncode == 0, r.stderr
    assert host.docker["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert host.docker["running"] == CH_NEW
    assert host.compose_file() == compose(CH_NEW)


def test_stop_failure_that_stopped_clickhouse_starts_it_again(tmp_path):
    """`unless-stopped` keeps a container stopped on purpose down: start it again."""
    host = Host(tmp_path, stop_fail={"ch1"}, stop_fail_stops={"ch1"})
    r = host.upgrade()
    assert r.returncode != 0
    assert "could not stop ClickHouse. It was started again" in r.stderr
    assert ["start", "ch1"] in host.docker["calls"]
    assert not host.docker["stopped"] and host.docker["running"] == CH_OLD
    assert host.compose_file() == compose(CH_OLD)


def test_stop_failure_that_cannot_start_clickhouse_again_says_it_may_be_stopped(tmp_path):
    host = Host(tmp_path, stop_fail={"ch1"}, stop_fail_stops={"ch1"}, start_fail={"ch1"})
    r = host.upgrade()
    assert r.returncode != 0
    assert "It may be stopped now: once docker answers again, run docker start ch1" in r.stderr
    assert host.compose_file() == compose(CH_OLD)


def test_stop_failure_after_an_interrupted_walk_does_not_start_the_older_container(tmp_path):
    """The record says 26.3 opened the data; the container's own image is 24.8."""
    host = Host(tmp_path, stop_fail={"ch1"}, stop_fail_stops={"ch1"})
    st = host.docker
    st["stopped"] = True
    host.state.write_text(json.dumps(st))
    (host.install / ".clickhouse-data-version").write_text("26.3\n")
    r = host.upgrade()
    assert r.returncode != 0
    assert "It may be stopped now; it is not started again here" in r.stderr
    assert ["start", "ch1"] not in host.docker["calls"]
    assert host.compose_file() == compose(f"{CH}:26.3-alpine")


@pytest.mark.skipif(not os.path.exists("/bin/dash"), reason="needs dash, the /bin/sh of Debian")
def test_lost_ssh_session_while_pulling_pins_the_running_version(tmp_path):
    """SIGHUP while the images are pulled: dash runs the EXIT trap only for trapped signals.

    The new compose file names 26.8 next to 24.8 data and nothing was started
    yet; without the pin-back the next `docker compose up -d` would jump.
    """
    host = Host(tmp_path)
    script = (host.prelude() + 'set_traps\n'
              'clickhouse_plan\nclickhouse_pull\nclickhouse_arm\n'
              'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
              # The foreground child prints PULLING itself, so it exists when
              # the hangup comes (a SIGHUP before the fork would wait out the sleep).
              "load_or_pull_images() { /bin/sh -c 'echo PULLING; exec /bin/sleep 30'; }\n"
              'load_or_pull_images\necho NOT_REACHED\n')
    proc = subprocess.Popen(["/bin/dash", "-c", script], env=host.env(), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        for line in proc.stdout:
            if line.strip() == "PULLING":
                break
        else:
            pytest.fail("never reached the pull")
        assert host.compose_file() == compose(CH_NEW)
        # The terminal hangs up: its whole process group gets SIGHUP.
        os.killpg(proc.pid, signal.SIGHUP)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert proc.returncode == 129, err
    assert "NOT_REACHED" not in out
    assert f"ClickHouse stays on {CH_OLD}" in err
    assert host.compose_file() == compose(CH_OLD)
    assert host.docker["started"] == []


def _interrupt_during(host, tmp_path, exec_target, sig):
    """Run the upgrade under dash and send SIG to its process group while
    `docker exec EXEC_TARGET` polls the server, like a lost SSH session or Ctrl-C."""
    flag = tmp_path / "polling"
    script = (host.prelude() + 'set_traps\n'
              'clickhouse_plan\nclickhouse_pull\nclickhouse_arm\n'
              'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
              f'docker() {{ if [ "$1 $2" = "exec {exec_target}" ]; then '
              f'echo x > "{flag}"; /bin/sleep 30; fi; command docker "$@"; }}\n'
              'start_stack() { echo STACK_STARTED; }\nprint_summary() { :; }\n'
              'start_or_prepare\necho NOT_REACHED\n')
    proc = subprocess.Popen(["/bin/dash", "-c", script], env=host.env(), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        for _ in range(600):
            if flag.exists() or proc.poll() is not None:
                break
            time.sleep(0.05)
        assert flag.exists(), "never reached the poll"
        os.killpg(proc.pid, sig)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert "NOT_REACHED" not in out and "STACK_STARTED" not in out
    return proc.returncode, err


@pytest.mark.parametrize("sig,rc", [(signal.SIGHUP, 129), (signal.SIGINT, 130)])
def test_interrupt_during_a_step_pins_the_newest_version_started(tmp_path, sig, rc):
    """A lost SSH session or Ctrl-C while 25.8 opens the data: the compose
    file must not name 26.8 next to data 26.3 has not opened, and the step
    server must not stay on the data."""
    if not os.path.exists("/bin/dash"):
        pytest.skip("needs dash")
    host = Host(tmp_path)
    code, err = _interrupt_during(host, tmp_path, "nodeglow-clickhouse-step-25.8", sig)
    assert code == rc, err
    assert host.compose_file() == compose(f"{CH}:25.8-alpine")
    assert (host.install / ".clickhouse-data-version").read_text() == "25.8\n"
    st = host.docker
    assert st["left"] == {}
    assert st["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine"]
    assert "run install.sh again" in err.lower()

    # Running install.sh again starts 25.8 once more, then goes on.
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert host.docker["started"][2:] == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert host.docker["running"] == CH_NEW
    assert host.compose_file() == compose(CH_NEW)
    assert not (host.install / ".clickhouse-data-version").exists()


def test_interrupt_after_a_parallel_recreate_keeps_the_target(tmp_path):
    """ClickHouse was recreated on 26.8 by someone else during the step: an
    interrupt must not pin the compose file below what may have opened the data."""
    if not os.path.exists("/bin/dash"):
        pytest.skip("needs dash")
    host = Host(tmp_path, recreate_at=f"{CH}:25.8-alpine")
    code, err = _interrupt_during(host, tmp_path, "nodeglow-clickhouse-step-25.8",
                                  signal.SIGHUP)
    assert code == 129, err
    assert host.compose_file() == compose(CH_NEW)
    assert host.docker["left"] == {}
    assert "recreated" in err


@pytest.mark.parametrize("sig,rc", [(signal.SIGHUP, 129), (signal.SIGINT, 130)])
def test_interrupt_while_the_target_starts_keeps_the_target(tmp_path, sig, rc):
    """Every step ran: the compose file names 26.8, the record stays until
    26.8 answers, and running install.sh again finishes."""
    if not os.path.exists("/bin/dash"):
        pytest.skip("needs dash")
    host = Host(tmp_path, slow_start=1000)
    code, err = _interrupt_during(host, tmp_path, "ch1", sig)
    assert code == rc, err
    assert host.compose_file() == compose(CH_NEW)
    assert (host.install / ".clickhouse-data-version").read_text() == "26.8\n"
    assert host.docker["left"] == {}
    assert "26.8 starts" in err
    st = host.docker
    st["silent"] = 0
    host.state.write_text(json.dumps(st))
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert host.docker["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine",
                                      f"{CH}:26.3-alpine"]
    assert host.docker["running"] == CH_NEW


def test_step_cleanup_failure_pins_the_running_version(tmp_path):
    host = Host(tmp_path, rm_fail={"old-step"})
    st = host.docker
    st["left"] = {"old-step": "org.nodeglow.clickhouse-step-of=ch1"}
    host.state.write_text(json.dumps(st))
    r = host.upgrade()
    assert r.returncode != 0
    assert "could not remove ClickHouse step container old-step" in r.stderr
    assert host.compose_file() == compose(CH_OLD)
    assert host.docker["started"] == [] and host.docker["running"] == CH_OLD


def test_failure_before_the_walk_pins_the_running_version(tmp_path):
    """E.g. `docker compose pull` fails after the new files are in place."""
    host = Host(tmp_path)
    r = host.run('trap cleanup EXIT\nclickhouse_plan\nclickhouse_pull\nclickhouse_arm\n'
                 'cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"\n'
                 'die "pulling images failed"\n')
    assert r.returncode != 0
    assert host.compose_file() == compose(CH_OLD)
    assert f"ClickHouse stays on {CH_OLD}" in r.stderr


def test_interrupt_before_the_new_compose_file_leaves_the_old_one(tmp_path):
    host = Host(tmp_path)
    r = host.run('trap cleanup EXIT\nclickhouse_plan\nclickhouse_pull\nclickhouse_arm\n'
                 'die "backup failed"\n')
    assert r.returncode != 0
    assert host.compose_file() == compose(CH_OLD)
    assert "ClickHouse stays on" not in r.stderr


def test_step_whose_stop_fails_is_still_removed(tmp_path):
    host = Host(tmp_path, stop_fail={"nodeglow-clickhouse-step-25.3"})
    r = host.upgrade(no_start=1)
    assert r.returncode != 0
    assert ["rm", "-f", "nodeglow-clickhouse-step-25.3"] in host.docker["calls"]
    assert "nodeglow-clickhouse-step-25.3" not in host.docker["left"]
    # 25.3 was started: ClickHouse is held there, never back on 24.8.
    assert host.compose_file() == compose(f"{CH}:25.3-alpine")


# ── No ClickHouse container, but its data kept (`docker compose down`) ───────


def no_container(tmp_path, **kw):
    kw.setdefault("installed", CH_OLD)
    kw.setdefault("data", "chdata")
    kw.setdefault("volumes", ["nodeglow_chdata"])
    return Host(tmp_path, running=None, **kw)


def assert_nothing_changed(host, r, compose_image):
    assert r.returncode != 0
    assert "NOT_REACHED" not in r.stdout and "STACK_STARTED" not in r.stdout
    d = host.docker
    assert d["started"] == [] and d["running"] is None
    assert not any(c[0] in ("pull", "stop", "run") or (c[0] == "compose" and "up" in c)
                   for c in d["calls"])
    assert f"image: {compose_image}" in host.compose_file()


def test_kept_data_without_a_container_is_not_started_on_the_target(tmp_path):
    """`docker compose down`, then install.sh: 26.8 must not open 24.8's data."""
    host = no_container(tmp_path)
    r = host.upgrade()
    assert_nothing_changed(host, r, CH_OLD)
    assert "no ClickHouse container, but its data is kept (volume nodeglow_chdata)" in r.stderr
    assert "docker compose up -d --no-deps clickhouse" in r.stderr


def test_kept_data_without_a_container_and_a_record_names_the_recorded_version(tmp_path):
    """A stack taken down after a failed walk: the record says 25.8."""
    host = no_container(tmp_path, installed=CH_NEW)
    (host.install / ".clickhouse-data-version").write_text("25.8\n")
    r = host.upgrade()
    assert_nothing_changed(host, r, CH_NEW)
    assert ("first set the clickhouse image in docker-compose.yml to "
            f"{CH}:25.8-alpine") in r.stderr
    assert (host.install / ".clickhouse-data-version").read_text() == "25.8\n"


def test_kept_data_without_a_container_refuses_a_downgrade(tmp_path):
    host = no_container(tmp_path, installed=CH_NEW, release=CH_OLD)
    r = host.run("clickhouse_plan; echo NOT_REACHED")
    assert_nothing_changed(host, r, CH_NEW)
    assert "cannot go back to an older version" in r.stderr


def test_kept_data_on_a_host_path_without_a_container_is_not_started(tmp_path):
    host = no_container(tmp_path, data="./chdata", volumes=[])
    (host.install / "chdata").mkdir()
    (host.install / "chdata" / "metadata").mkdir()
    r = host.upgrade()
    assert_nothing_changed(host, r, CH_OLD)
    assert "its data is kept (host path ./chdata)" in r.stderr


def test_unreadable_compose_project_counts_as_kept_data(tmp_path):
    host = no_container(tmp_path)
    fake = host.bin / "docker"
    fake.write_text(fake.read_text().replace('"name": "nodeglow"', '"nam": "x"'))
    r = host.upgrade()
    assert_nothing_changed(host, r, CH_OLD)
    assert "compose project cannot be read" in r.stderr


@pytest.mark.parametrize("case", ["fresh volume", "empty host path", "same version"])
def test_no_container_without_old_data_starts_the_release(tmp_path, case):
    if case == "fresh volume":
        host = no_container(tmp_path, volumes=[])
    elif case == "empty host path":
        host = no_container(tmp_path, data="./chdata", volumes=[])
        (host.install / "chdata").mkdir()
    else:  # down and up again on the same ClickHouse version
        host = no_container(tmp_path, installed=CH_NEW)
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert "STACK_STARTED" in r.stdout
    assert host.docker["started"] == [] and host.docker["running"] == CH_NEW


# ── 2.0.0's data behind the guard of the compose file ────────────────────────
#
# 2.0.0's own install.sh copies the new compose file and runs `docker compose
# up -d`: the container is recreated on 26.8, and the guard refuses the data.


def test_rerun_after_2_0_0_install_sh_walks_guarded_data_from_24_8(tmp_path):
    host = Host(tmp_path, running=CH_NEW, guarded=True)
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert "moving it from 24.8" in r.stdout
    d = host.docker
    assert d["started"] == [f"{CH}:25.3-alpine", f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert d["running"] == CH_NEW and not d["guarded"]
    assert host.compose_file() == compose(CH_NEW)


@pytest.mark.parametrize("record,started", [
    ("25.3", ["25.3", "25.8", "26.3"]),
    ("25.8", ["25.8", "26.3"]),
    ("26.3", ["26.3"]),
])
def test_guarded_26_8_after_an_interrupted_walk_resumes_from_the_record(tmp_path, record,
                                                                         started):
    """A walk died; then `docker compose up -d` recreated ClickHouse on 26.8.

    The guard keeps 26.8 off the data. The record must not be outvoted by the
    container's image: the walk goes on from it and starts it once more.
    """
    host = Host(tmp_path, running=CH_NEW, guarded=True)
    (host.install / ".clickhouse-data-version").write_text(record + "\n")
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    assert f"moving it from {record}" in r.stdout
    d = host.docker
    assert d["started"] == [f"{CH}:{v}-alpine" for v in started]
    assert d["running"] == CH_NEW and not d["guarded"]
    assert host.compose_file() == compose(CH_NEW)
    assert not (host.install / ".clickhouse-data-version").exists()


def test_recreated_meanwhile_during_a_step_is_walked_on_the_next_run(tmp_path):
    """While 25.8 fails, a parallel `docker compose up -d` recreates ClickHouse
    on 26.8, which the guard keeps off the data. The next install.sh moves the
    data on instead of waiting for a 26.8 that never starts."""
    host = Host(tmp_path, fail={f"{CH}:25.8-alpine"}, recreate_at=f"{CH}:25.8-alpine")
    r = host.upgrade()
    assert r.returncode != 0
    assert "recreated meanwhile" in r.stderr
    assert host.compose_file() == compose(CH_NEW)
    assert (host.install / ".clickhouse-data-version").read_text() == "25.8\n"

    state = host.docker
    state.update(guarded=True, fail=[], started=[], recreate_at=None)
    host.state.write_text(json.dumps(state))
    r = host.upgrade()
    assert r.returncode == 0, r.stderr
    d = host.docker
    assert d["started"] == [f"{CH}:25.8-alpine", f"{CH}:26.3-alpine"]
    assert d["running"] == CH_NEW and not d["guarded"]


def test_guarded_data_and_a_failed_pull_change_nothing(tmp_path):
    host = Host(tmp_path, running=CH_NEW, guarded=True, pull_fail={f"{CH}:25.8-alpine"})
    r = host.upgrade()
    assert r.returncode != 0
    assert f"could not pull {CH}:25.8-alpine" in r.stderr
    assert not any(c[0] == "stop" for c in host.docker["calls"])
    # The release file is not in place yet: the installed one names 26.8,
    # which the guard keeps off the data.
    assert host.compose_file() == compose(CH_NEW)


def test_stopped_26_8_on_its_own_data_is_left_alone(tmp_path):
    host = Host(tmp_path, running=CH_NEW, release=CH_NEW)
    state = host.docker
    state["stopped"] = True
    host.state.write_text(json.dumps(state))
    r = host.upgrade(no_start=1)
    assert r.returncode == 0, r.stderr
    assert not any(c[0] in ("pull", "stop") for c in host.docker["calls"])


def test_unreadable_data_refuses_instead_of_guessing(tmp_path):
    host = Host(tmp_path, running=CH_NEW, guarded=True, probe_rc=125)
    r = host.run("clickhouse_plan; echo NOT_REACHED")
    assert r.returncode != 0
    assert "its data cannot be looked into" in r.stderr
    assert "NOT_REACHED" not in r.stdout
    assert not any(c[0] in ("pull", "stop") for c in host.docker["calls"])
