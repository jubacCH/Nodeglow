"""install.sh moves 2.0.0 installations to the one backend image.

2.0.0 wrote NODEGLOW_BACKEND_IMAGE=nodeglow-backend or
nodeglow-backend-community into .env. An upgrade drops both names, so the
compose default (nodeglow-backend) applies; an image of the operator's own is
kept. A fresh installation does not write the key at all.
"""
import os
import subprocess
import textwrap

import pytest

INSTALL_SH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install.sh"))


@pytest.fixture(autouse=True)
def _needs_sh():
    if subprocess.run(["sh", "-c", "true"]).returncode != 0:
        pytest.skip("no /bin/sh")


def _write_env(install, upgrade, body=""):
    script = textwrap.dedent(f"""\
        NODEGLOW_INSTALL_SOURCED=1 . "{INSTALL_SH}"
        INSTALL_DIR="{install}"; UPGRADE={upgrade}; VERSION=2.1.0
        REGISTRY=""; OFFLINE_BUNDLE=""
        write_env
        """)
    install.mkdir(exist_ok=True)
    if body:
        (install / ".env").write_text(body)
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return (install / ".env").read_text(), res.stdout


OLD_ENV = ("NODEGLOW_VERSION=2.0.0\n"
           "# nodeglow-backend (enterprise features, need a license) or\n"
           "# nodeglow-backend-community (pure AGPL).\n"
           "NODEGLOW_BACKEND_IMAGE={image}\n"
           "NODEGLOW_REGISTRY=ghcr.io/jubacch\n"
           "SECRET_KEY=keep-me\n")


@pytest.mark.parametrize("image", ["nodeglow-backend-community", "nodeglow-backend"])
def test_upgrade_of_a_2_0_0_install_drops_the_image_choice(tmp_path, image):
    env, out = _write_env(tmp_path / "install", 1, OLD_ENV.format(image=image))
    assert "NODEGLOW_BACKEND_IMAGE=" not in env
    assert "NODEGLOW_VERSION=2.1.0\n" in env
    assert "SECRET_KEY=keep-me\n" in env
    assert "NODEGLOW_REGISTRY=ghcr.io/jubacch\n" in env
    assert ("switched from nodeglow-backend-community" in out) == (image != "nodeglow-backend")


@pytest.mark.parametrize("line", ["  NODEGLOW_BACKEND_IMAGE=nodeglow-backend-community",
                                  "\texport NODEGLOW_BACKEND_IMAGE='nodeglow-backend'",
                                  'export  NODEGLOW_BACKEND_IMAGE="nodeglow-backend"'])
def test_upgrade_drops_a_hand_edited_image_choice(tmp_path, line):
    # every line env_get reads must also be removed
    env, _ = _write_env(tmp_path / "install", 1,
                        f"NODEGLOW_VERSION=2.0.0\n{line}\nSECRET_KEY=keep-me\n")
    assert "NODEGLOW_BACKEND_IMAGE" not in env
    assert "SECRET_KEY=keep-me\n" in env


def test_upgrade_keeps_an_image_of_your_own(tmp_path):
    env, _ = _write_env(tmp_path / "install", 1, OLD_ENV.format(image="my-backend"))
    assert "NODEGLOW_BACKEND_IMAGE=my-backend\n" in env


def test_fresh_install_writes_no_image_choice(tmp_path):
    env, _ = _write_env(tmp_path / "install", 0)
    assert "NODEGLOW_BACKEND_IMAGE" not in env
    assert "community" not in env
    assert "NODEGLOW_VERSION=2.1.0\n" in env


def test_edition_option_is_accepted_and_ignored(tmp_path):
    script = textwrap.dedent(f"""\
        NODEGLOW_INSTALL_SOURCED=1 . "{INSTALL_SH}"
        parse_args --edition community --dir "{tmp_path}/x"
        echo "dir=$INSTALL_DIR"
        """)
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert "--edition is no longer needed" in res.stderr
    assert f"dir={tmp_path}/x" in res.stdout
