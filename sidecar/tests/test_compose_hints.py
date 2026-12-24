"""Every `docker compose up` that an operator is told to run is safe for ClickHouse.

Compose recreates a dependency whose config changed when it brings up a
service. ``nodeglow`` and ``frontend`` depend on ``clickhouse``, so while the
compose file names a newer ClickHouse than the one running (after an update
from 2.0.0, or when a failed move is retried) a plain ``up -d nodeglow``
starts that version straight on the data. A hint that names a service must
therefore use ``--no-deps``, unless the service has no dependencies.

The updater runs the ClickHouse catch-up when it starts. A retry hint for it
must use ``--force-recreate``: after a failed catch-up its service is
unchanged, and a plain ``up -d`` leaves the old container running.
"""
import os
import re

import image_update as iu

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SOURCES = [
    "README.md",
    "docs/INSTALL.md",
    "docs/OPERATIONS.md",
    "scripts/install.sh",
    *(f"sidecar/{name}" for name in sorted(os.listdir(os.path.join(ROOT, "sidecar")))
      if name.endswith(".py")),
]
# `docker compose up` or install.sh's `dc up`, then options and service names.
UP_RE = re.compile(r"\b(?:docker compose|dc) up((?:[ \t]+[-\w=.]+)*)")


def _services():
    """Service name -> whether it has ``depends_on`` (no YAML parser in CI)."""
    services, section, name = {}, None, None
    with open(os.path.join(ROOT, "docker-compose.release.yml"), encoding="utf-8") as f:
        for line in f:
            if re.match(r"^\S", line):
                section = line.split(":")[0]
            elif section == "services" and (m := re.match(r"^  ([\w-]+):\s*$", line)):
                name = m.group(1)
                services[name] = False
            elif section == "services" and name and re.match(r"^    depends_on:", line):
                services[name] = True
    return services


def _up_commands():
    for rel in SOURCES:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                for m in UP_RE.finditer(line):
                    yield f"{rel}:{lineno}", m.group(0), m.group(1).split()


def test_the_release_compose_file_has_the_assumed_dependencies():
    services = _services()
    assert services["nodeglow"] and services["frontend"]
    assert not services["clickhouse"] and not services["db"]


def test_the_updater_service_has_no_dependencies():
    # 2.0.0's updater runs the update to this release. When its handoff fails
    # it tells the operator to run `docker compose up -d updater` (without
    # --no-deps), with the new compose file in place and ClickHouse still on
    # 24.8. That command is safe only while the updater depends on nothing:
    # a dependency on nodeglow would recreate ClickHouse on the new version.
    services = _services()
    assert "updater" in services and not services["updater"]


def test_every_compose_up_naming_a_service_with_dependencies_uses_no_deps():
    services = _services()
    seen, bad = 0, []
    for where, command, args in _up_commands():
        named = [a for a in args if a in services]
        if any(services[name] for name in named):
            seen += 1
            if "--no-deps" not in args:
                bad.append(f"{where}: {command}")
    assert seen, "the scan found no command at all"
    assert not bad, "\n".join(bad)


def test_every_hint_that_restarts_the_updater_recreates_it_without_deps():
    hints = [(where, command, args) for where, command, args in _up_commands()
             if "updater" in args]
    assert hints
    for where, command, args in hints:
        assert "--no-deps" in args, f"{where}: {command}"
    assert "--no-deps" in iu.UPDATER_RECREATE_CMD.split()
    assert "--force-recreate" in iu.UPDATER_RECREATE_CMD.split()
