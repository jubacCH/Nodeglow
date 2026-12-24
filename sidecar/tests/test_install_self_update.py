"""install.sh replaces its own copy in the install dir without breaking the run.

The documented upgrade is ``cd /opt/nodeglow && sudo sh install.sh``: the shell
reads the very file that install_files() replaces with the new release's copy.
"""
import os
import subprocess
import textwrap

import pytest

INSTALL_SH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install.sh"))

# More than any shell reads ahead, so the rest of the running script has to
# come from the file after the copy.
PADDING = "".join(f"# padding line {i:05d} -------------------------------------\n"
                  for i in range(2000))


@pytest.fixture(autouse=True)
def _needs_sh():
    if subprocess.run(["sh", "-c", "true"]).returncode != 0:
        pytest.skip("no /bin/sh")


def _setup(tmp_path, new_content):
    src = tmp_path / "src"
    install = tmp_path / "install"
    src.mkdir()
    install.mkdir()
    for d in (src, install):
        (d / "clickhouse").mkdir()
    (src / "docker-compose.yml").write_text("services: {}\n")
    (src / "clickhouse" / "config.xml").write_text("<x/>\n")
    (src / "clickhouse" / "init.sql").write_text("SELECT 1;\n")
    # The running (old) copy: loads the real functions, copies the files,
    # then still has a long way to go, like the real script after install_files.
    running = install / "install.sh"
    running.write_text(textwrap.dedent(f"""\
        NODEGLOW_INSTALL_SOURCED=1 . "{INSTALL_SH}"
        SRC_DIR="{src}"; INSTALL_DIR="{install}"; UPGRADE=0; VERSION=9.9.9
        install_files
        """) + PADDING + "echo UPGRADE-FINISHED\n")
    if new_content is None:
        os.link(running, src / "install.sh")
    else:
        (src / "install.sh").write_text(new_content)
    return src, install


def _run(install):
    return subprocess.run(["sh", "install.sh"], cwd=install, capture_output=True,
                          text=True, timeout=60)


def test_running_copy_is_replaced_without_breaking_the_run(tmp_path):
    # Different content of a similar size: an in-place rewrite would make the
    # shell continue in the middle of these lines.
    new = "exit 7 # a newer install.sh ----------------------------------\n" * 2500
    _, install = _setup(tmp_path, new)
    res = _run(install)
    assert res.returncode == 0, res.stderr
    assert "UPGRADE-FINISHED" in res.stdout
    assert (install / "install.sh").read_text() == new
    assert not list(install.glob("install.sh.new.*"))
    assert (install / "VERSION").read_text() == "9.9.9\n"


def test_same_file_as_source_is_left_alone(tmp_path):
    _, install = _setup(tmp_path, None)
    before = (install / "install.sh").read_text()
    res = _run(install)
    assert res.returncode == 0, res.stderr
    assert "UPGRADE-FINISHED" in res.stdout
    assert (install / "install.sh").read_text() == before


# Size of scripts/install.sh in v2.0.0 (`git show v2.0.0:scripts/install.sh |
# wc -c`). That release still copies the new install.sh over its running copy,
# so after its main() returns the shell reads on in the *new* file from this
# byte offset. Whatever starts there must not run as a command.
V2_0_0_INSTALL_SH_SIZE = 23897


def _shells():
    found = []
    for sh in ("sh", "dash", "bash"):
        if subprocess.run(["sh", "-c", f"command -v {sh}"],
                          capture_output=True).returncode == 0:
            found.append(sh)
    return found


def test_2_0_0_offset_is_the_lone_brace_closing_is_deploy_dir():
    # The comment above is_deploy_dir in install.sh promises this byte. An
    # edit above it moves the brace; re-size the padding comment there.
    data = open(INSTALL_SH, "rb").read()
    off = V2_0_0_INSTALL_SH_SIZE
    assert data[off - 1:off + 2] == b"\n}\n", data[off - 40:off + 40]
    assert data[:off].rsplit(b"\n", 4)[-4] == b"is_deploy_dir() {"


@pytest.mark.parametrize("shell", _shells())
def test_upgrade_from_2_0_0_runs_nothing_from_the_new_copy(tmp_path, shell):
    target = tmp_path / "install.sh"
    head = "set -eu\n"
    tail = f'cp "{INSTALL_SH}" "$0"\n'
    pad = V2_0_0_INSTALL_SH_SIZE - len(head) - len(tail)
    # Comment lines, the last one cut to fit.
    filler = ("# old install.sh " + "-" * 60 + "\n") * (pad // 78 + 1)
    filler = filler[: pad - 1] + "\n"
    body = head + filler + tail
    assert len(body.encode()) == V2_0_0_INSTALL_SH_SIZE
    target.write_text(body)
    res = subprocess.run([shell, "install.sh"], cwd=tmp_path, capture_output=True,
                         text=True, timeout=60)
    # Only a parse error is acceptable: no output, no "not found", no other
    # command run. If this fails, an edit to install.sh moved a complete
    # command line to this offset; move it (e.g. pad a comment) so the 2.0.0
    # shell hits a syntax error again.
    assert res.stdout == ""
    errors = res.stderr.strip().splitlines()
    assert len(errors) == 1 and "syntax error" in errors[0].lower(), res.stderr
    assert res.returncode == 2, res.stderr
